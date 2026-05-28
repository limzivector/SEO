import os
import json
import re

log_path = r"C:\Users\Dell XPS\.gemini\antigravity\brain\1ade7aa6-b772-476f-9d67-e79007cdf949\.system_generated\logs\transcript.jsonl"

if not os.path.exists(log_path):
    print("Log file not found!")
    exit(1)

print("Searching transcript.jsonl for GA4 related keywords...")

keywords = ["ga4", "analytics", "property", "id", "39797054865", "4951669237", "friendly-bazaar-327503"]
found_lines = []

with open(log_path, 'r', encoding='utf-8') as f:
    for line_num, line in enumerate(f, 1):
        try:
            data = json.loads(line)
            content_str = json.dumps(data)
            
            # Check if any keyword matches
            match = False
            for kw in keywords:
                if kw.lower() in content_str.lower():
                    match = True
                    break
            
            if match:
                # print a summary of the matched step
                step_idx = data.get("step_index", line_num)
                source = data.get("source", "UNKNOWN")
                step_type = data.get("type", "UNKNOWN")
                print(f"Step {step_idx} | Source: {source} | Type: {step_type}")
                
                # Check for 9-digit numbers in the json content
                all_nums = re.findall(r'\b\d{9}\b', content_str)
                if all_nums:
                    print(f"  9-digit numbers found: {all_nums}")
                
                # If content is short, print it, otherwise show a snippet
                content = data.get("content", "")
                if isinstance(content, str) and content:
                    snippet = content[:300].replace('\n', ' ')
                    print(f"  Content: {snippet}...")
                print("-" * 50)
        except Exception as e:
            pass
