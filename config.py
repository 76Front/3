import os
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID")) if os.getenv("ADMIN_CHAT_ID") else None
OPENAI_PROXY = os.getenv("OPENAI_PROXY", None)

print("✅ TOKEN:", TOKEN)
print("✅ OPENAI_API_KEY:", OPENAI_API_KEY[:10], "...")
print("✅ ADMIN_CHAT_ID:", ADMIN_CHAT_ID)
print("✅ PROXY:", OPENAI_PROXY)
