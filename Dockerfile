FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY tests tests
COPY migrations migrations
COPY alembic.ini .
COPY entrypoint.sh .
RUN groupadd --system reminder && useradd --system --gid reminder --home-dir /srv reminder \
    && chmod 755 /srv/entrypoint.sh && chown -R reminder:reminder /srv
USER reminder
EXPOSE 8080
ENTRYPOINT ["/srv/entrypoint.sh"]
