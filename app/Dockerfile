FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir --progress-bar off -r requirements.txt

COPY --chown=10001:10001 app.py .

RUN useradd -m test1 -u 10001
USER 10001

EXPOSE 5000

CMD ["gunicorn" , "-b" , "0.0.0.0:5000" , "--workers", "1" , "--threads", "4" , "app:app"]
