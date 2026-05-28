import os
from dotenv import load_dotenv

load_dotenv()

print("Environment Variables:")
print("-" * 50)
for k, v in os.environ.items():
    # Mask secrets
    if any(s in k.lower() for s in ["secret", "token", "key", "password", "auth"]):
        print(f"{k}: [MASKED] (Length: {len(v)})")
    else:
        print(f"{k}: {v}")
