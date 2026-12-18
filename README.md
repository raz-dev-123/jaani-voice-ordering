pip install -r requirements.txt
cp .env.example .env           
python -m pytest tests         
python simulate.py             
ANTHROPIC_API_KEY
uvicorn server:app --port 8000
ngrok http 8000    