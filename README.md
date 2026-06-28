# Cyrus Lei's Portfolio

A personal portfolio website built with Flask.

## Local Development

1. Install dependencies:
```bash
pip install -r requirements.txt
```

2. Run the server:
```bash
python app.py
```

3. Open http://127.0.0.1:907

## Deployment

### Render

1. Push this project to GitHub
2. Sign in to [Render](https://render.com/) and create a new `Web Service`
3. Connect the GitHub repository
4. Render can detect `render.yaml` automatically, or use these settings manually:
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `gunicorn app:app`
5. Deploy the service

Notes:
- Render provides the `PORT` environment variable automatically
- Local development still works with `python app.py`
- If your free service sleeps, the first request after inactivity may take a little longer

### PythonAnywhere

1. Sign up at pythonanywhere.com
2. Upload all files
3. Create a virtual environment
4. Install dependencies: `pip install -r requirements.txt`
5. Configure web app
