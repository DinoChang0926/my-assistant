from src.config import settings
import os
from dotenv import load_dotenv

load_dotenv()

print(f"Token in the environment: {'set' if os.getenv('TELEGRAM_BOT_TOKEN') else 'missing'}")

if settings.TELEGRAM_BOT_TOKEN:
    print("Token is SET in settings.")
else:
    print("Token is NONE/EMPTY in settings.")
