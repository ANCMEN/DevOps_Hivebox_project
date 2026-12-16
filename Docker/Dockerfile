FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt ../app/requirements.txt 

RUN pip install --no-cache-dir --progress-bar off -r requirements.txt

RUN useradd test1
USER test1

EXPOSE 5000

CMD ["gunocorn" , "-b" , "0.0.0.0:5000" , "--workers 1" , "--threads 4" , "app:app"]
