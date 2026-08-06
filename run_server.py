import uvicorn
import asyncio
from src.api import create_app
import httpx
from threading import Thread

app = create_app('.')

def run():
    uvicorn.run(app, host='127.0.0.1', port=9092, log_level='warning')

async def main():
    import time
    t = Thread(target=run, daemon=True)
    t.start()
    time.sleep(2)
    
    async with httpx.AsyncClient() as client:
        r = await client.get('http://127.0.0.1:9092/metrics')
        print(r.status_code)
        print(r.json())

if __name__ == "__main__":
    asyncio.run(main())
