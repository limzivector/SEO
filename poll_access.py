import os
import time
from google.oauth2 import service_account
from googleapiclient.discovery import build
from dotenv import load_dotenv

load_dotenv()

KEY_FILE = 'service-account.json'
ENV_FILE = '.env'

if not os.path.exists(KEY_FILE):
    print("service-account.json not found!")
    exit(1)

def check_access():
    discovered_ga4_property_id = None
    discovered_gsc_site = None
    
    # 1. Check GA4 access via Admin API
    try:
        credentials = service_account.Credentials.from_service_account_file(
            KEY_FILE,
            scopes=['https://www.googleapis.com/auth/analytics.readonly']
        )
        admin_service = build('analyticsadmin', 'v1beta', credentials=credentials)
        accounts_response = admin_service.accounts().list().execute()
        accounts = accounts_response.get('accounts', [])
        
        if accounts:
            print(f"GA4 accounts found: {len(accounts)}")
            for account in accounts:
                account_name = account['name']
                properties_response = admin_service.properties().list(filter=f"parent:{account_name}").execute()
                properties = properties_response.get('properties', [])
                if properties:
                    # Select the first GA4 property found
                    prop = properties[0]
                    # Format: properties/123456789 -> 123456789
                    discovered_ga4_property_id = prop['name'].split('/')[-1]
                    print(f"Discovered GA4 Property: {prop['displayName']} (ID: {discovered_ga4_property_id})")
                    break
    except Exception as e:
        print(f"GA4 access check failed: {e}")
        
    # 2. Check GSC access
    try:
        credentials = service_account.Credentials.from_service_account_file(
            KEY_FILE,
            scopes=['https://www.googleapis.com/auth/webmasters.readonly']
        )
        gsc_service = build('searchconsole', 'v1', credentials=credentials)
        site_list = gsc_service.sites().list().execute()
        sites = site_list.get('siteEntry', [])
        if sites:
            discovered_gsc_site = sites[0]['siteUrl']
            print(f"Discovered GSC Site: {discovered_gsc_site}")
    except Exception as e:
        print(f"GSC access check failed: {e}")
        
    return discovered_ga4_property_id, discovered_gsc_site

def save_to_env(key, value):
    if not os.path.exists(ENV_FILE):
        with open(ENV_FILE, 'w') as f:
            f.write("")
            
    with open(ENV_FILE, 'r') as f:
        lines = f.readlines()
        
    updated = False
    new_lines = []
    for line in lines:
        if line.strip().startswith(f"{key}="):
            new_lines.append(f'{key}="{value}"\n')
            updated = True
        else:
            new_lines.append(line)
            
    if not updated:
        new_lines.append(f'{key}="{value}"\n')
        
    with open(ENV_FILE, 'w') as f:
        f.writelines(new_lines)
    print(f"Saved {key}={value} to .env")

# Run active check
ga4_id, gsc_site = check_access()
if ga4_id:
    save_to_env("GA4_PROPERTY_ID", ga4_id)
if gsc_site:
    save_to_env("GSC_SITE_URL", gsc_site)
    
if ga4_id or gsc_site:
    print("SUCCESS: Configured new values!")
else:
    print("No new access detected yet.")
