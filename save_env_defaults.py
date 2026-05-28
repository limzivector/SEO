import os
from dotenv import load_dotenv

load_dotenv()

ENV_FILE = '.env'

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

# Save defaults
save_to_env("GA4_PROPERTY_ID", "424504211")
save_to_env("GSC_SITE_URL", "https://stuccochampions.com/")
