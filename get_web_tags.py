import urllib.request
import re

urls = [
    "https://stuccochampions.com",
    "https://vectorinstallations.com",
    "https://businessmoving.com",
    "https://www.stuccox.com"
]

for url in urls:
    print(f"\nFetching {url}...")
    try:
        req = urllib.request.Request(
            url, 
            headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            html = response.read().decode('utf-8', errors='ignore')
            
            # Find GTM or GA4 tags (G-XXXXX, AW-XXXXX, GTM-XXXXX)
            tags = re.findall(r'\b(?:G|AW|GTM)-[A-Z0-9]+\b', html)
            if tags:
                print(f"  Found tags: {list(set(tags))}")
            else:
                print("  No GTM/GA4 tags found in HTML source.")
                
            # Search for anything like gtag('config', ...)
            configs = re.findall(r"gtag\('config',\s*'([^']+)'\)", html)
            if configs:
                print(f"  gtag configs: {configs}")
                
    except Exception as e:
        print(f"  Error fetching: {e}")
