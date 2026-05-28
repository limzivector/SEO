import os
import requests
from dotenv import load_dotenv
from google.oauth2.credentials import Credentials
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import RunReportRequest, DateRange, Dimension, Metric

load_dotenv()

client_id = os.environ.get("GOOGLE_ADS_CLIENT_ID")
client_secret = os.environ.get("GOOGLE_ADS_CLIENT_SECRET")
refresh_token = os.environ.get("GOOGLE_ADS_REFRESH_TOKEN")
property_id = os.environ.get("GA4_PROPERTY_ID")

if not (client_id and client_secret and refresh_token and property_id):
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

client = BetaAnalyticsDataClient(credentials=creds)

try:
    print(f"Connecting to live GA4 Property: {property_id}...")
    request = RunReportRequest(
        property=f"properties/{property_id}",
        dimensions=[Dimension(name="pagePath")],
        metrics=[Metric(name="screenPageViews")],
        date_ranges=[DateRange(start_date="30daysAgo", end_date="today")],
        limit=5
    )
    
    response = client.run_report(request)
    
    print("\n[SUCCESS] Successfully fetched Google Analytics 4 report!")
    print("\nTop 5 Pages by Views (Last 30 Days):")
    print("-" * 50)
    
    if not response.rows:
        print("No traffic data found in this property for the last 30 days.")
    else:
        for row in response.rows:
            page = row.dimension_values[0].value
            views = row.metric_values[0].value
            print(f"Page: {page:<35} Views: {views}")
except Exception as e:
    print(f"\n[ERROR] Failed to run report: {e}")
