import os
import sys
import requests
from datetime import datetime, timedelta
from flask import Flask, jsonify, request, render_template
from dotenv import load_dotenv
from google.oauth2.credentials import Credentials

# Load environment variables
load_dotenv(override=True)

app = Flask(__name__, template_folder='templates')

KEY_FILE = 'service-account.json'  # SA fallback

# --- HELPERS: MOCK DATA GENERATORS ---
def get_mock_gsc_data():
    """Generates premium sample data for Google Search Console."""
    end_date = datetime.now() - timedelta(days=1)
    daily = []
    
    for i in range(30, 0, -1):
        date_str = (end_date - timedelta(days=i)).strftime('%Y-%m-%d')
        # Simulate organic clicks fluctuating between 25 and 65
        base_clicks = 40 + (i % 7) * 3 - (i % 5) * 2
        daily.append({
            "date": date_str,
            "clicks": base_clicks,
            "impressions": base_clicks * 20 + (i % 3) * 50
        })
        
    totals = {
        "clicks": sum(d["clicks"] for d in daily),
        "impressions": sum(d["impressions"] for d in daily),
        "ctr": 4.8,
        "position": 2.4
    }
    
    top_queries = [
        {"query": "stucco repair contractors", "clicks": 340, "impressions": 2500, "ctr": 13.6, "position": 1.2},
        {"query": "office movers orange county", "clicks": 180, "impressions": 1200, "ctr": 15.0, "position": 2.1},
        {"query": "best stucco repair", "clicks": 150, "impressions": 3100, "ctr": 4.8, "position": 3.4},
        {"query": "commercial moving services", "clicks": 90, "impressions": 850, "ctr": 10.5, "position": 2.8},
        {"query": "stucco inspection company", "clicks": 65, "impressions": 1100, "ctr": 5.9, "position": 4.2}
    ]
    
    return {
        "status": "success",
        "is_demo": True,
        "active_site": "https://myinstantbook.com",
        "all_sites": ["https://myinstantbook.com"],
        "totals": totals,
        "top_queries": top_queries,
        "daily": daily
    }

def get_mock_ga4_data():
    """Generates premium sample data for Google Analytics 4."""
    end_date = datetime.now() - timedelta(days=1)
    daily = []
    
    for i in range(30, 0, -1):
        date_str = (end_date - timedelta(days=i)).strftime('%Y-%m-%d')
        # Simulate active users fluctuating between 280 and 480
        users = 350 + (i % 9) * 15 - (i % 4) * 20
        daily.append({
            "date": date_str,
            "users": users,
            "sessions": int(users * 1.2),
            "views": int(users * 2.8)
        })
        
    totals = {
        "users": sum(d["users"] for d in daily),
        "sessions": sum(d["sessions"] for d in daily),
        "views": sum(d["views"] for d in daily)
    }
    
    top_pages = [
        {"path": "/", "views": 12450, "users": 8900},
        {"path": "/pricing", "views": 4320, "users": 2800},
        {"path": "/blog/seo-marketing-tips", "views": 2150, "users": 1800},
        {"path": "/services/stucco-repair", "views": 1850, "users": 1200},
        {"path": "/contact", "views": 980, "users": 750}
    ]
    
    top_sources = [
        {"source": "google / organic", "sessions": 5400},
        {"source": "google / cpc", "sessions": 3200},
        {"source": "direct / none", "sessions": 1800},
        {"source": "newsletter / email", "sessions": 650}
    ]
    
    return {
        "status": "success",
        "is_demo": True,
        "totals": totals,
        "daily": daily,
        "top_pages": top_pages,
        "top_sources": top_sources
    }

def get_mock_ads_data(customer_id='4951669237'):
    """Generates premium sample data for Google Ads."""
    end_date = datetime.now() - timedelta(days=1)
    daily = []
    
    for i in range(30, 0, -1):
        date_str = (end_date - timedelta(days=i)).strftime('%Y-%m-%d')
        # Simulate paid clicks fluctuating between 40 and 110
        clicks = 75 + (i % 8) * 6 - (i % 6) * 8
        cost = clicks * 4.25  # Avg CPC $4.25
        daily.append({
            "date": date_str,
            "clicks": clicks,
            "impressions": clicks * 15,
            "cost": round(cost, 2)
        })
        
    totals = {
        "clicks": sum(d["clicks"] for d in daily),
        "impressions": sum(d["impressions"] for d in daily),
        "cost": round(sum(d["cost"] for d in daily), 2),
        "conversions": 164,
        "ctr": 6.8
    }
    
    campaigns = [
        {"id": 101, "name": "Brand Search Campaign", "status": "ENABLED", "clicks": 1240, "impressions": 15200, "cost": 5270.00, "conversions": 94, "ctr": 8.16},
        {"id": 102, "name": "Need Stucco Repair Services?", "status": "ENABLED", "clicks": 850, "impressions": 12400, "cost": 3612.50, "conversions": 48, "ctr": 6.85},
        {"id": 103, "name": "Office Moving - Orange County", "status": "ENABLED", "clicks": 430, "impressions": 8500, "cost": 2150.00, "conversions": 22, "ctr": 5.06}
    ]
    
    return {
        "status": "success",
        "is_demo": True,
        "active_account": customer_id,
        "all_accounts": ["4951669237", "1350904384", "2168461549"],
        "totals": totals,
        "campaigns": campaigns,
        "daily": daily
    }

def get_oauth_credentials(scopes):
    """Refreshes and returns OAuth2 credentials using .env keys."""
    client_id = os.environ.get("GOOGLE_ADS_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_ADS_CLIENT_SECRET")
    refresh_token = os.environ.get("GOOGLE_ADS_REFRESH_TOKEN")
    
    if not (client_id and client_secret and refresh_token):
        return None
        
    try:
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
            return Credentials(
                token=access_token,
                refresh_token=refresh_token,
                token_uri=url,
                client_id=client_id,
                client_secret=client_secret
            )
    except Exception as e:
        print(f"Error refreshing OAuth credentials: {e}")
        
    return None

# --- API STATUS ENDPOINT ---
@app.route('/api/status')
def get_status():
    """Returns the authentication status of GSC, GA4, and Google Ads credentials."""
    gsc_ga4_auth = os.path.exists(KEY_FILE)
    
    ads_vars = [
        "GOOGLE_ADS_DEVELOPER_TOKEN",
        "GOOGLE_ADS_CLIENT_ID",
        "GOOGLE_ADS_CLIENT_SECRET",
        "GOOGLE_ADS_REFRESH_TOKEN"
    ]
    ads_auth = all(os.environ.get(var) for var in ads_vars)
    
    return jsonify({
        "gsc_ga4_auth": gsc_ga4_auth,
        "ads_auth": ads_auth,
        "service_account_email": "calliope-analytics@friendly-bazaar-327503.iam.gserviceaccount.com" if gsc_ga4_auth else None
    })

# --- GOOGLE SEARCH CONSOLE API ---
@app.route('/api/gsc')
def get_gsc_data():
    """Fetches organic search performance metrics from Google Search Console (with OAuth & mock fallback)."""
    # 1. Try OAuth first!
    credentials = get_oauth_credentials(['https://www.googleapis.com/auth/webmasters.readonly'])
    
    # 2. Fallback to Service Account if OAuth not configured
    if not credentials:
        if os.path.exists(KEY_FILE):
            try:
                from google.oauth2 import service_account
                credentials = service_account.Credentials.from_service_account_file(
                    KEY_FILE,
                    scopes=['https://www.googleapis.com/auth/webmasters.readonly']
                )
            except Exception as e:
                print(f"Failed to load GSC service account: {e}")
                
    if not credentials:
        return jsonify(get_mock_gsc_data())

    try:
        from googleapiclient.discovery import build
        service = build('searchconsole', 'v1', credentials=credentials)
        
        # 1. Fetch available sites
        site_list = service.sites().list().execute()
        sites = site_list.get('siteEntry', [])
        
        if not sites:
            # Authenticated but no sites shared -> return Mock data so dashboard is gorgeous!
            return jsonify(get_mock_gsc_data())
            
        # Select the first site or a specific one provided via query
        site_url = request.args.get('site_url') or sites[0]['siteUrl']
        
        # 2. Get aggregate metrics for the last 30 days
        end_date = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
        start_date = (datetime.now() - timedelta(days=31)).strftime('%Y-%m-%d')
        
        agg_request = {
            'startDate': start_date,
            'endDate': end_date
        }
        
        agg_response = service.searchanalytics().query(siteUrl=site_url, body=agg_request).execute()
        agg_rows = agg_response.get('rows', [])
        
        totals = {"clicks": 0, "impressions": 0, "ctr": 0, "position": 0}
        if agg_rows:
            totals["clicks"] = sum(row.get('clicks', 0) for row in agg_rows)
            totals["impressions"] = sum(row.get('impressions', 0) for row in agg_rows)
            totals["ctr"] = (totals["clicks"] / totals["impressions"] * 100) if totals["impressions"] > 0 else 0
            totals["position"] = sum(row.get('position', 0) for row in agg_rows) / len(agg_rows)
            


        # 3. Get top queries (keywords)
        query_request = {
            'startDate': start_date,
            'endDate': end_date,
            'dimensions': ['query'],
            'rowLimit': 10
        }
        query_response = service.searchanalytics().query(siteUrl=site_url, body=query_request).execute()
        query_rows = query_response.get('rows', [])
        
        top_queries = []
        for row in query_rows:
            top_queries.append({
                "query": row['keys'][0],
                "clicks": row.get('clicks', 0),
                "impressions": row.get('impressions', 0),
                "ctr": row.get('ctr', 0) * 100,
                "position": row.get('position', 0)
            })

        # 4. Get daily data for trendline
        daily_request = {
            'startDate': start_date,
            'endDate': end_date,
            'dimensions': ['date']
        }
        daily_response = service.searchanalytics().query(siteUrl=site_url, body=daily_request).execute()
        daily_rows = daily_response.get('rows', [])
        daily_data = sorted([
            {
                "date": row['keys'][0],
                "clicks": row.get('clicks', 0),
                "impressions": row.get('impressions', 0)
            }
            for row in daily_rows
        ], key=lambda x: x['date'])

        return jsonify({
            "status": "success",
            "is_demo": False,
            "active_site": site_url,
            "all_sites": [s['siteUrl'] for s in sites],
            "totals": totals,
            "top_queries": top_queries,
            "daily": daily_data
        })

    except Exception as e:
        # Fallback to premium Mock GSC data if anything goes wrong (e.g. timeout or auth issue)
        print(f"GSC live API error (falling back to Mock GSC data): {e}")
        return jsonify(get_mock_gsc_data())

# --- GOOGLE ANALYTICS 4 API ---
@app.route('/api/ga4')
def get_ga4_data():
    """Fetches key traffic metrics from Google Analytics 4 (with OAuth & mock fallback)."""
    property_id = request.args.get('property_id') or os.environ.get('GA4_PROPERTY_ID')
    
    # 1. Try OAuth first!
    credentials = get_oauth_credentials(['https://www.googleapis.com/auth/analytics.readonly'])
    
    # 2. Fallback to Service Account if OAuth not configured
    if not credentials:
        if os.path.exists(KEY_FILE):
            try:
                from google.oauth2 import service_account
                credentials = service_account.Credentials.from_service_account_file(
                    KEY_FILE,
                    scopes=['https://www.googleapis.com/auth/analytics.readonly']
                )
            except Exception as e:
                print(f"Failed to load GA4 service account: {e}")
                
    if not credentials or not property_id:
        return jsonify(get_mock_ga4_data())

    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import RunReportRequest, DateRange, Dimension, Metric

        client = BetaAnalyticsDataClient(credentials=credentials)
        
        # 1. Fetch 30-day overall trend and totals
        trend_request = RunReportRequest(
            property=f"properties/{property_id}",
            dimensions=[Dimension(name="date")],
            metrics=[
                Metric(name="activeUsers"),
                Metric(name="sessions"),
                Metric(name="screenPageViews")
            ],
            date_ranges=[DateRange(start_date="30daysAgo", end_date="today")]
        )
        trend_response = client.run_report(trend_request)
        
        totals = {"users": 0, "sessions": 0, "views": 0}
        daily_trend = []
        
        for row in trend_response.rows:
            date_str = row.dimension_values[0].value
            formatted_date = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
            
            users = int(row.metric_values[0].value)
            sessions = int(row.metric_values[1].value)
            views = int(row.metric_values[2].value)
            
            totals["users"] += users
            totals["sessions"] += sessions
            totals["views"] += views
            
            daily_trend.append({
                "date": formatted_date,
                "users": users,
                "sessions": sessions,
                "views": views
            })
            


        # Sort trend daily
        daily_trend = sorted(daily_trend, key=lambda x: x['date'])
        
        # 2. Fetch Top Landing Pages
        pages_request = RunReportRequest(
            property=f"properties/{property_id}",
            dimensions=[Dimension(name="pagePath")],
            metrics=[Metric(name="screenPageViews"), Metric(name="activeUsers")],
            date_ranges=[DateRange(start_date="30daysAgo", end_date="today")],
            limit=10
        )
        pages_response = client.run_report(pages_request)
        
        top_pages = []
        for row in pages_response.rows:
            top_pages.append({
                "path": row.dimension_values[0].value,
                "views": int(row.metric_values[0].value),
                "users": int(row.metric_values[1].value)
            })
            
        # 3. Fetch Top Sources
        sources_request = RunReportRequest(
            property=f"properties/{property_id}",
            dimensions=[Dimension(name="sessionSourceMedium")],
            metrics=[Metric(name="sessions")],
            date_ranges=[DateRange(start_date="30daysAgo", end_date="today")],
            limit=10
        )
        sources_response = client.run_report(sources_request)
        
        top_sources = []
        for row in sources_response.rows:
            top_sources.append({
                "source": row.dimension_values[0].value,
                "sessions": int(row.metric_values[0].value)
            })

        return jsonify({
            "status": "success",
            "is_demo": False,
            "totals": totals,
            "daily": daily_trend,
            "top_pages": top_pages,
            "top_sources": top_sources
        })

    except Exception as e:
        print(f"GA4 live API error (falling back to Mock GA4 data): {e}")
        return jsonify(get_mock_ga4_data())

# --- GOOGLE ADS API ---
@app.route('/api/ads')
def get_ads_data():
    """Fetches paid campaign performance metrics from Google Ads (with mock fallback)."""
    customer_id = request.args.get('customer_id')
    
    ads_vars = ["GOOGLE_ADS_DEVELOPER_TOKEN", "GOOGLE_ADS_CLIENT_ID", "GOOGLE_ADS_CLIENT_SECRET", "GOOGLE_ADS_REFRESH_TOKEN"]
    if not all(os.environ.get(var) for var in ads_vars):
        # Credentials missing -> return gorgeous Mock Ads data
        return jsonify(get_mock_ads_data(customer_id or "4951669237"))

    try:
        from google.ads.googleads.client import GoogleAdsClient
        
        credentials = {
            "developer_token": os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN"),
            "client_id": os.environ.get("GOOGLE_ADS_CLIENT_ID"),
            "client_secret": os.environ.get("GOOGLE_ADS_CLIENT_SECRET"),
            "refresh_token": os.environ.get("GOOGLE_ADS_REFRESH_TOKEN"),
            "use_proto_plus": True
        }
        
        client = GoogleAdsClient.load_from_dict(credentials)
        customer_service = client.get_service("CustomerService")
        
        # 1. Fetch available customer accounts
        accessible_customers = customer_service.list_accessible_customers()
        accounts = [resource.split('/')[-1] for resource in accessible_customers.resource_names]
        
        if not accounts:
            return jsonify(get_mock_ads_data(customer_id or "4951669237"))
            
        default_account = "4951669237" if "4951669237" in accounts else accounts[0]
        active_customer = customer_id or default_account
        
        # 2. Query campaigns for performance statistics
        ga_service = client.get_service("GoogleAdsService")
        
        business = request.args.get('business', '').lower()
        
        # Define campaign filter based on business profile
        def matches_business(campaign_name):
            name_lower = campaign_name.lower()
            if business == 'stucco':
                return 'stucco' in name_lower
            elif business == 'vector':
                return any(w in name_lower for w in ['vector', 'cabling', 'structured'])
            elif business == 'moving':
                return any(w in name_lower for w in ['moving', 'move', 'bmg', 'office'])
            return True

        query = """
            SELECT 
                campaign.id, 
                campaign.name, 
                campaign.status, 
                metrics.clicks, 
                metrics.impressions, 
                metrics.cost_micros, 
                metrics.conversions,
                metrics.ctr
            FROM campaign 
            WHERE segments.date DURING LAST_30_DAYS
        """
        
        search_request = client.get_type("SearchGoogleAdsRequest")
        search_request.customer_id = str(active_customer)
        search_request.query = query
        
        response = ga_service.search(request=search_request)
        
        campaigns = []
        totals = {"clicks": 0, "impressions": 0, "cost": 0.0, "conversions": 0.0, "ctr": 0.0}
        
        for row in response:
            campaign = row.campaign
            if not matches_business(campaign.name):
                continue
                
            metrics = row.metrics
            cost = float(metrics.cost_micros) / 1000000.0
            
            totals["clicks"] += metrics.clicks
            totals["impressions"] += metrics.impressions
            totals["cost"] += cost
            totals["conversions"] += float(metrics.conversions)
            
            campaigns.append({
                "id": campaign.id,
                "name": campaign.name,
                "status": str(campaign.status),
                "clicks": metrics.clicks,
                "impressions": metrics.impressions,
                "cost": round(cost, 2),
                "conversions": float(metrics.conversions),
                "ctr": round(metrics.ctr * 100, 2)
            })
            
        totals["ctr"] = round((totals["clicks"] / totals["impressions"] * 100), 2) if totals["impressions"] > 0 else 0.0
        totals["cost"] = round(totals["cost"], 2)
        totals["conversions"] = round(totals["conversions"], 2)
        
        # 3. Query Daily Performance for Trendline
        daily_query = """
            SELECT 
                campaign.name,
                segments.date,
                metrics.clicks,
                metrics.impressions,
                metrics.cost_micros
            FROM campaign
            WHERE segments.date DURING LAST_30_DAYS
        """
        daily_request = client.get_type("SearchGoogleAdsRequest")
        daily_request.customer_id = str(active_customer)
        daily_request.query = daily_query
        
        daily_response = ga_service.search(request=daily_request)
        daily_data_dict = {}
        
        for row in daily_response:
            campaign_name = row.campaign.name
            if not matches_business(campaign_name):
                continue
                
            metrics = row.metrics
            date = row.segments.date
            cost = float(metrics.cost_micros) / 1000000.0
            
            # Aggregate by date across campaigns
            if date not in daily_data_dict:
                daily_data_dict[date] = {"clicks": 0, "impressions": 0, "cost": 0.0}
            daily_data_dict[date]["clicks"] += metrics.clicks
            daily_data_dict[date]["impressions"] += metrics.impressions
            daily_data_dict[date]["cost"] += cost

        daily_data = [
            {
                "date": date,
                "clicks": val["clicks"],
                "impressions": val["impressions"],
                "cost": round(val["cost"], 2)
            }
            for date, val in daily_data_dict.items()
        ]
        daily_data = sorted(daily_data, key=lambda x: x['date'])

        return jsonify({
            "status": "success",
            "is_demo": False,
            "active_account": active_customer,
            "all_accounts": accounts,
            "totals": totals,
            "campaigns": campaigns,
            "daily": daily_data
        })

    except Exception as e:
        print(f"Ads live API error (falling back to Mock Ads data): {e}")
        return jsonify(get_mock_ads_data(customer_id or "4951669237"))

# --- FRONTEND ROUTE ---
@app.route('/')
def home():
    """Serves the primary dashboard application HTML page."""
    return render_template('index.html')

if __name__ == '__main__':
    app.run(debug=True, port=5000)
