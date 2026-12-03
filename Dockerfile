FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY tests tests
COPY migrations migrations
COPY alembic.ini .
RUN groupadd --system reminder && useradd --system --gid reminder --home-dir /srv reminder \
    && chown -R reminder:reminder /srv
USER reminder
EXPOSE 8000
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
