FROM python:3.12-slim

WORKDIR /app
COPY webapp/ ./webapp/
COPY sample/ ./sample/
COPY config.example.properties ./

EXPOSE 6570
CMD ["python3", "webapp/server.py", "--host", "0.0.0.0", "--port", "6570"]
