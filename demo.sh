#!/bin/bash
TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 .venv/bin/python main.py serve &
PID=$!
sleep 3
echo "POST /crawl"
curl -s -X POST -H "Content-Type: application/json" -d '{"seeds": ["https://fastapi.tiangolo.com/", "https://docs.python.org/3/"]}' http://localhost:8000/crawl
echo "====="
sleep 2
echo "GET /crawl"
curl -s http://localhost:8000/crawl
echo "====="
echo "GET /documents?page_size=1"
curl -s "http://localhost:8000/documents?page_size=1"
echo "====="
echo "GET /search?q=python&k=1"
curl -s "http://localhost:8000/search?q=python&k=1"
echo "====="
echo "GET /metrics"
curl -s http://localhost:8000/metrics
echo "====="
kill $PID
wait $PID 2>/dev/null
echo "Server closed"
TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 .venv/bin/python main.py verify
TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 .venv/bin/python main.py repair
TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 .venv/bin/python main.py vacuum
