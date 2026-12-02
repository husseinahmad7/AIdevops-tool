FROM docker.io/library/python:3.11-alpine AS dependencies
RUN pip install --no-cache-dir --target=/dependencies 'psycopg[binary]>=3.2,<4'

FROM docker.io/library/python:3.11-alpine
COPY --from=dependencies /dependencies /usr/local/lib/python3.11/site-packages
WORKDIR /app
COPY app.py .
USER 1000
CMD ["python", "app.py"]
