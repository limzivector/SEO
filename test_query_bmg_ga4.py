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

client = BetaAnalyticsDataClient(credentials=creds)

# Test all properties
properties = {
    "Stucco Champions": "424504211",
    "vectorinstallations.com": "354127339",
    "Business Moving Group - GA4": "496703739"
}

for name, pid in properties.items():
    try:
        print(f"\nConnecting to live GA4 Property: {name} (ID: {pid})...")
        request = RunReportRequest(
            property=f"properties/{pid}",
            dimensions=[Dimension(name="date")],
            metrics=[Metric(name="activeUsers"), Metric(name="screenPageViews")],
            date_ranges=[DateRange(start_date="30daysAgo", end_date="today")]
        )
        response = client.run_report(request)
        
        total_users = sum(int(row.metric_values[0].value) for row in response.rows)
        total_views = sum(int(row.metric_values[1].value) for row in response.rows)
        print(f"  Success! Active users: {total_users} | Page views: {total_views}")
        print(f"  Daily rows: {len(response.rows)}")
    except Exception as e:
        print(f"  Failed: {e}")
